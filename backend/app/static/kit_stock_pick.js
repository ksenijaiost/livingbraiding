/**
 * Выбор комплекта из наличия: строки, таблица списания по видам заготовок.
 */
(function (global) {
  "use strict";

  var suggestCurrent = null;
  var suggestCache = Object.create(null);

  function fetchJson(url, opts) {
    var force = !!(opts && opts.force);
    if (!force && Object.prototype.hasOwnProperty.call(suggestCache, url)) {
      return Promise.resolve(suggestCache[url]);
    }
    if (!force && suggestCurrent && suggestCurrent.url === url) {
      return suggestCurrent.promise;
    }
    if (suggestCurrent) {
      suggestCurrent.controller.abort();
      suggestCurrent = null;
    }
    var controller = new AbortController();
    var promise = fetch(url, { signal: controller.signal, credentials: "same-origin" })
      .then(function (res) {
        if (!res.ok) return { kits: [], failed: true };
        return res.json();
      })
      .then(function (data) {
        var payload = data && typeof data === "object" ? data : { kits: [] };
        if (!force && !payload.failed && !payload.aborted) suggestCache[url] = payload;
        return payload;
      })
      .catch(function (err) {
        if (err && err.name === "AbortError") return { kits: [], aborted: true };
        return { kits: [] };
      })
      .finally(function () {
        if (suggestCurrent && suggestCurrent.controller === controller) suggestCurrent = null;
      });
    suggestCurrent = { url: url, controller: controller, promise: promise };
    return promise;
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function conditionLabel(row) {
    var c = String((row && (row.condition || row.condition_label)) || "NEW").toUpperCase();
    if (c === "USED" || c === "BU") return "б/у";
    if (c === "MIXED") return "смеш";
    return "нов";
  }

  function usedPctLabel(row) {
    if (conditionLabel(row) === "нов") return "—";
    var p = row && row.used_price_pct;
    if (p == null || p === "" || Number(p) === 100) return "—";
    return String(p) + "%";
  }

  function kitData(rowEl) {
    return rowEl._lbKitData || rowEl._visitStockKit || null;
  }

  function hasKeyedBreakdown(kit) {
    return !!(kit && kit.inventory_keyed && Array.isArray(kit.per_key) && kit.per_key.length);
  }

  function breakdownWrapHtml() {
    return (
      '<div class="lb-kit-breakdown-wrap" style="margin-top:8px; display:none;">' +
      '<label style="margin-bottom:4px; display:block;">Состав по видам</label>' +
      '<div style="overflow-x:auto;">' +
      '<table class="lb-kit-breakdown-table" style="width:100%; border-collapse:collapse; font-size:13px; min-width:320px;">' +
      "<thead><tr>" +
      '<th style="text-align:left; padding:4px 6px; border-bottom:1px solid #e5e7eb;">Вид</th>' +
      '<th style="text-align:left; padding:4px 6px; border-bottom:1px solid #e5e7eb;">Сост. / % б/у</th>' +
      '<th style="text-align:left; padding:4px 6px; border-bottom:1px solid #e5e7eb;">Доступно</th>' +
      '<th style="text-align:left; padding:4px 6px; border-bottom:1px solid #e5e7eb;">Списать</th>' +
      "</tr></thead><tbody></tbody></table></div></div>"
    );
  }

  function modeAndPriceHtml(opts) {
    var o = opts || {};
    var entire = !!o.useEntire;
    var afc = o.amountFromClient != null && o.amountFromClient !== "" ? String(o.amountFromClient) : "";
    return (
      '<div class="lb-kit-mode-wrap" style="margin-top:8px;">' +
      '<div class="muted" style="margin-bottom:4px;">Списание</div>' +
      '<label style="display:inline-flex;align-items:center;gap:6px;margin-right:14px;cursor:pointer;">' +
      '<input type="radio" class="lb-kit-mode-radio" data-mode="entire" ' +
      (entire ? "checked " : "") +
      "/> Весь комплект (все доступные заготовки)</label>" +
      '<label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;">' +
      '<input type="radio" class="lb-kit-mode-radio" data-mode="piece" ' +
      (!entire ? "checked " : "") +
      "/> Поштучно</label>" +
      '<input type="checkbox" class="lb-kit-use-entire vsk-use-entire" style="display:none;" ' +
      (entire ? "checked " : "") +
      "/>" +
      "</div>" +
      '<div data-lb-kit-simple-wrap class="lb-kit-blanks-simple-wrap" style="margin-top:8px;">' +
      "<label>Сколько заготовок списать</label>" +
      '<input type="number" class="lb-kit-blanks-simple vsk-blanks-used" min="0" step="1" value="' +
      esc(o.blanksUsed != null ? o.blanksUsed : "") +
      '" style="max-width:8rem;" />' +
      "</div>" +
      breakdownWrapHtml() +
      '<div class="lb-kit-price-block" style="margin-top:10px;padding-top:8px;border-top:1px solid #e5e7eb;">' +
      '<div style="font-size:13px;">Посчитано: <strong class="lb-kit-calc-price">—</strong> ₽' +
      ' <span class="lb-kit-stock-price-note muted" style="font-size:12px;margin-left:6px;"></span></div>' +
      '<div style="margin-top:6px;display:flex;flex-wrap:wrap;align-items:center;gap:8px 12px;">' +
      "<label style=\"margin:0;\">С клиента, ₽</label>" +
      '<input type="number" class="lb-kit-amount-from-client" min="0" step="1" value="' +
      esc(afc) +
      '" style="max-width:8rem;" placeholder="как посчитано" />' +
      "</div>" +
      '<p class="muted" style="font-size:12px;margin:6px 0 0;">Если пусто — берём посчитанную цену. Это отдельная сумма: в цену услуги не входит.</p>' +
      "</div>"
    );
  }

  function ensureBreakdownWrap(rowEl) {
    var wrap = rowEl.querySelector(".lb-kit-breakdown-wrap");
    if (!wrap) {
      var host = rowEl.querySelector("[data-lb-kit-pick-after-selected]") || rowEl;
      host.insertAdjacentHTML("beforeend", breakdownWrapHtml());
      wrap = rowEl.querySelector(".lb-kit-breakdown-wrap");
    }
    return wrap;
  }

  function renderBreakdownTable(rowEl, kit, initialBreakdown) {
    var perKey = hasKeyedBreakdown(kit) ? kit.per_key : [];
    var wrap = ensureBreakdownWrap(rowEl);
    var tbody = wrap ? wrap.querySelector("tbody") : null;
    if (!tbody) return;
    tbody.innerHTML = "";
    if (!perKey.length) {
      wrap.style.display = "none";
      syncEntireUi(rowEl);
      return;
    }
    var hint = wrap.querySelector(".lb-kit-edit-qty-hint");
    var ownTotal = parseInt(String(kit.own_used_total || 0), 10) || 0;
    if (ownTotal > 0) {
      if (!hint) {
        hint = document.createElement("p");
        hint.className = "muted lb-kit-edit-qty-hint";
        hint.style.cssText = "font-size:12px;margin:0 0 6px;";
        wrap.insertBefore(hint, wrap.firstChild);
      }
      hint.textContent = "Укажите итоговое количество для визита.";
      hint.style.display = "";
    } else if (hint) {
      hint.style.display = "none";
    }
    var init = initialBreakdown && typeof initialBreakdown === "object" ? initialBreakdown : {};
    perKey.forEach(function (pk) {
      var key = String(pk.key || "");
      var avail = parseInt(String(pk.qty_max_for_client != null ? pk.qty_max_for_client : pk.qty_free || 0), 10) || 0;
      var ownUsed = parseInt(String(pk.own_used || 0), 10) || 0;
      var availLabel = String(avail);
      if (ownUsed > 0) {
        availLabel += ' <span class="muted" style="font-size:11px;">(из них ' + ownUsed + " уже списаны этим визитом)</span>";
      }
      var takeNum = null;
      if (init[key] != null && String(init[key]).trim() !== "") {
        takeNum = parseInt(String(init[key]), 10);
        if (isNaN(takeNum) || takeNum < 0) takeNum = null;
      }
      if (takeNum == null && ownUsed > 0) takeNum = ownUsed;
      var takeVal = takeNum != null ? String(takeNum) : "";
      var tr = document.createElement("tr");
      tr.innerHTML =
        '<td style="padding:4px 6px;">' + esc(pk.label || key) + "</td>" +
        '<td style="padding:4px 6px;" class="muted">' +
        esc(conditionLabel(pk)) +
        (usedPctLabel(pk) !== "—" ? " · " + esc(usedPctLabel(pk)) : "") +
        "</td>" +
        '<td style="padding:4px 6px;">' +
        availLabel +
        "</td>" +
        '<td style="padding:4px 6px;"><input type="number" class="lb-kit-bd-take" data-kit-key="' +
        esc(key) +
        '" data-initial-take="' +
        esc(takeVal) +
        '" min="0" max="' +
        avail +
        '" step="1" value="' +
        esc(takeVal) +
        '" style="width:4.5rem;" /></td>';
      tbody.appendChild(tr);
    });
    tbody.querySelectorAll(".lb-kit-bd-take").forEach(function (inp) {
      inp.addEventListener("input", function () {
        syncRowBreakdownHidden(rowEl);
        if (typeof rowEl._lbOnChange === "function") rowEl._lbOnChange();
      });
      inp.addEventListener("change", function () {
        syncRowBreakdownHidden(rowEl);
        if (typeof rowEl._lbOnChange === "function") rowEl._lbOnChange();
      });
    });
    syncEntireUi(rowEl);
  }

  function readBreakdownFromInputs(rowEl, opts) {
    var out = {};
    var editMode = !!(opts && opts.editMode);
    var any = false;
    rowEl.querySelectorAll(".lb-kit-bd-take").forEach(function (inp) {
      var k = inp.getAttribute("data-kit-key") || "";
      if (!k) return;
      var raw = String(inp.value == null ? "" : inp.value).trim();
      if (raw === "") {
        if (editMode) {
          // Пустой инпут на edit = оставить как было (data-initial-take / own).
          var keep = parseInt(String(inp.getAttribute("data-initial-take") || ""), 10);
          if (!isNaN(keep) && keep > 0) {
            out[k] = keep;
            any = true;
          }
        }
        return;
      }
      var v = parseInt(raw, 10);
      if (isNaN(v) || v < 0) v = 0;
      any = true;
      if (editMode) {
        // Явный 0 на edit тоже передаём (вернуть на остаток); create — только >0.
        out[k] = v;
      } else if (v > 0) {
        out[k] = v;
      }
    });
    if (!any) return null;
    if (!editMode) return Object.keys(out).length ? out : null;
    return out;
  }

  function readBreakdownFromHidden(rowEl) {
    var hid = rowEl.querySelector(".vsk-breakdown, .lb-kit-breakdown-hidden, [data-lb-kit-breakdown-hidden]");
    if (!hid || !String(hid.value || "").trim()) return null;
    try {
      var parsed = JSON.parse(hid.value);
      var out = {};
      if (parsed && typeof parsed === "object") {
        Object.keys(parsed).forEach(function (k) {
          var v = parseInt(String(parsed[k] || 0), 10) || 0;
          if (k && v > 0) out[k] = v;
        });
      }
      return Object.keys(out).length ? out : null;
    } catch (e) {
      return null;
    }
  }

  function isVisitEditMode() {
    return !!global.__lbVisitEditMode;
  }

  function readBreakdown(rowEl) {
    var opts = { editMode: isVisitEditMode() };
    var fromInputs = readBreakdownFromInputs(rowEl, opts);
    if (fromInputs) return fromInputs;
    if (isVisitEditMode()) return fromInputs; // на edit пустые инпуты уже развёрнуты в keep; null = явные нули
    return readBreakdownFromHidden(rowEl);
  }

  function syncRowBreakdownHidden(rowEl) {
    var hid = rowEl.querySelector(".vsk-breakdown, .lb-kit-breakdown-hidden, [data-lb-kit-breakdown-hidden]");
    if (!hid) return;
    var fromInputs = readBreakdownFromInputs(rowEl, { editMode: isVisitEditMode() });
    if (fromInputs) {
      // На edit сохраняем и нули (явный возврат на остаток).
      var payload = {};
      Object.keys(fromInputs).forEach(function (k) {
        var v = parseInt(String(fromInputs[k] || 0), 10) || 0;
        if (isVisitEditMode() || v > 0) payload[k] = v;
      });
      hid.value = JSON.stringify(payload);
      return;
    }
    // Не затираем hidden, если инпуты пусты (например, ещё не отрисована таблица).
  }

  function entireCheckbox(rowEl) {
    return rowEl.querySelector(".lb-kit-use-entire, .vsk-use-entire, input[name$=\"_stock_use_entire\"], input[name=\"visit_stock_use_entire\"], input[name=\"visit_extra_stock_use_entire\"], input[name=\"sale_stock_use_entire\"], input[name=\"own_extra_stock_use_entire\"]");
  }

  function isEntireMode(rowEl) {
    var entireRadio = rowEl.querySelector('.lb-kit-mode-radio[data-mode="entire"]');
    if (entireRadio) return !!entireRadio.checked;
    var ue = entireCheckbox(rowEl);
    return !!(ue && ue.checked);
  }

  function syncModeHiddenCheckbox(rowEl) {
    var ue = entireCheckbox(rowEl);
    if (ue) ue.checked = isEntireMode(rowEl);
  }

  function simpleBlanksInput(rowEl) {
    return rowEl.querySelector(".lb-kit-blanks-simple, .vsk-blanks-used, input[name$=\"_stock_kit_pieces\"], input[name$=\"_stock_blanks_used\"], input[name=\"visit_stock_kit_pieces\"], input[name=\"visit_extra_stock_kit_pieces\"], input[name=\"sale_stock_kit_pieces\"], input[name=\"own_extra_stock_blanks_used\"]");
  }

  function syncEntireUi(rowEl) {
    syncModeHiddenCheckbox(rowEl);
    var entire = isEntireMode(rowEl);
    var kit = kitData(rowEl);
    var keyed = hasKeyedBreakdown(kit);
    var wrap = rowEl.querySelector(".lb-kit-breakdown-wrap");
    var simpleWrap = rowEl.querySelector("[data-lb-kit-simple-wrap]");
    if (keyed && wrap) {
      wrap.style.display = entire ? "none" : "block";
      if (simpleWrap) simpleWrap.style.display = "none";
    } else if (simpleWrap) {
      simpleWrap.style.display = entire ? "none" : "block";
      if (wrap) wrap.style.display = "none";
    }
    var simple = simpleBlanksInput(rowEl);
    if (simple) {
      simple.disabled = entire;
      if (entire) simple.value = "";
    }
    rowEl.querySelectorAll(".lb-kit-bd-take").forEach(function (inp) {
      inp.disabled = entire;
      if (entire) inp.value = "";
    });
    if (entire) {
      var hidClr = rowEl.querySelector(".vsk-breakdown, .lb-kit-breakdown-hidden, [data-lb-kit-breakdown-hidden]");
      if (hidClr) hidClr.value = "";
    } else {
      syncRowBreakdownHidden(rowEl);
    }
  }

  function stockKitRowHtml(opts) {
    var o = opts || {};
    var idx = o.index || 1;
    var searchClass = o.searchClass || "vsk-search-q";
    var title = o.title || "Комплект " + idx;
    var showRemove = !!o.showRemove;
    return (
      '<div class="lb-kit-stock-row visit-stock-kit-row card" style="margin-top:10px;background:#fafafa;">' +
      '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;margin-bottom:6px;">' +
      '<strong class="lb-kit-row-title vsk-row-title">' +
      esc(title) +
      "</strong>" +
      (showRemove
        ? '<button type="button" class="secondary lb-kit-remove-row vsk-remove-row" style="padding:2px 10px;">Убрать строку</button>'
        : "") +
      "</div>" +
      '<input type="hidden" class="vsk-kit-id lb-kit-id" value="' +
      esc(o.kitId || "") +
      '" />' +
      '<input type="hidden" class="vsk-breakdown lb-kit-breakdown-hidden" value="" />' +
      "<label>Комплект *</label>" +
      '<div class="row" style="align-items:flex-end;">' +
      '<div style="flex:1;"><input type="search" class="' +
      searchClass +
      ' lb-kit-search-q" autocomplete="off" placeholder="Артикул или название — ввод или «Найти»" value="" /></div>' +
      '<div><button type="button" class="secondary lb-kit-find-btn vsk-find-btn">Найти</button></div>' +
      "</div>" +
      '<ul class="vsk-suggest-list lb-kit-suggest-list" style="list-style:none;padding:0;margin:10px 0 0;max-height:220px;overflow:auto;"></ul>' +
      '<div class="vsk-selected-box lb-kit-selected-box card" style="margin-top:10px;background:#f8fafc;' +
      (o.kitId ? "" : "display:none;") +
      '">' +
      '<p class="vsk-selected-line lb-kit-selected-line" style="margin:0;"></p>' +
      '<p class="vsk-selected-reserve lb-kit-selected-reserve" style="margin:8px 0 0; padding:8px 10px; background:#fffbeb; border:1px solid #fbbf24; border-radius:8px; font-size:13px; color:#92400e; display:none;"></p>' +
      '<div data-lb-kit-pick-after-selected="1">' +
      modeAndPriceHtml(o) +
      "</div></div></div>"
    );
  }

  function collectStockKitLines(wrapEl, rowSelector) {
    var sel = rowSelector || ".lb-kit-stock-row, .visit-stock-kit-row";
    var lines = [];
    var editMode = isVisitEditMode();
    (wrapEl ? wrapEl.querySelectorAll(sel) : document.querySelectorAll(sel)).forEach(function (row) {
      var kid = parseInt(String((row.querySelector(".lb-kit-id, .vsk-kit-id") || {}).value || "0"), 10) || 0;
      if (kid <= 0) return;
      var ue = isEntireMode(row);
      var kit = kitData(row);
      var bd = ue ? null : readBreakdown(row);
      var bu = 0;
      if (bd) {
        Object.keys(bd).forEach(function (k) {
          bu += parseInt(String(bd[k] || 0), 10) || 0;
        });
        if (!editMode) {
          var posOnly = {};
          Object.keys(bd).forEach(function (k) {
            var v = parseInt(String(bd[k] || 0), 10) || 0;
            if (v > 0) posOnly[k] = v;
          });
          bd = Object.keys(posOnly).length ? posOnly : null;
        } else {
          // edit: убрать ключи с 0 из payload для склада, blanks_used уже 0 если все нули
          var cleaned = {};
          Object.keys(bd).forEach(function (k) {
            var v = parseInt(String(bd[k] || 0), 10) || 0;
            if (v > 0) cleaned[k] = v;
          });
          bd = Object.keys(cleaned).length ? cleaned : null;
        }
      } else if (!ue) {
        var simpleRaw = String((simpleBlanksInput(row) || {}).value || "").trim();
        if (editMode && simpleRaw === "") {
          var initSimple = parseInt(
            String((simpleBlanksInput(row) || {}).getAttribute("data-initial-take") || ""),
            10
          );
          bu = !isNaN(initSimple) && initSimple > 0 ? initSimple : 0;
        } else {
          bu = parseInt(simpleRaw || "0", 10) || 0;
        }
        // Один вид в комплекте + введено общее кол-во → собрать breakdown явно.
        if (bu > 0 && hasKeyedBreakdown(kit) && kit.per_key.length === 1) {
          var onlyKey = String(kit.per_key[0].key || "");
          if (onlyKey) {
            bd = {};
            bd[onlyKey] = bu;
          }
        }
      }
      if (!ue && bd) {
        var hid = row.querySelector(".vsk-breakdown, .lb-kit-breakdown-hidden, [data-lb-kit-breakdown-hidden]");
        if (hid) hid.value = JSON.stringify(bd);
      }
      var afcEl = row.querySelector(".lb-kit-amount-from-client");
      var afcRaw = afcEl ? String(afcEl.value || "").trim() : "";
      var afc = afcRaw === "" ? null : Math.max(0, parseFloat(afcRaw.replace(",", ".")) || 0);
      lines.push({ kit_id: kid, use_entire: ue, blanks_used: bu, breakdown: bd, amount_from_client: afc });
    });
    return lines;
  }

  function renumberRows(wrapEl) {
    if (!wrapEl) return;
    var rows = wrapEl.querySelectorAll(".lb-kit-stock-row, .visit-stock-kit-row");
    rows.forEach(function (row, i) {
      var t = row.querySelector(".lb-kit-row-title, .vsk-row-title");
      if (t) t.textContent = "Комплект " + (i + 1);
      var rm = row.querySelector(".lb-kit-remove-row, .vsk-remove-row");
      if (rm) rm.style.display = i === 0 ? "none" : "";
    });
  }

  function bindStockKitRow(rowEl, opts) {
    if (!rowEl || rowEl.getAttribute("data-lb-kit-bound") === "1") return;
    rowEl.setAttribute("data-lb-kit-bound", "1");
    var o = opts || {};
    rowEl._lbOnChange = o.onChange || null;
    var suggestUrl = o.suggestUrl;
    var stockLineFn = o.stockLineFn || function (k) {
      return (k.sku || "") + " — " + (k.title || "");
    };
    var onPickExtra = o.onPick || null;

    function pickKit(k) {
      var hid = rowEl.querySelector(".lb-kit-id, .vsk-kit-id");
      if (hid) hid.value = String(k.id || "");
      rowEl._lbKitData = k;
      rowEl._visitStockKit = k;
      var label = stockLineFn(k);
      var box = rowEl.querySelector(".lb-kit-selected-box, .vsk-selected-box");
      var lineEl = rowEl.querySelector(".lb-kit-selected-line, .vsk-selected-line");
      var resEl = rowEl.querySelector(".lb-kit-selected-reserve, .vsk-selected-reserve");
      if (box) box.style.display = "block";
      if (lineEl) lineEl.innerHTML = "Выбрано: <strong>" + esc(label) + "</strong>";
      if (resEl && k.is_reserved) {
        resEl.style.display = "block";
        resEl.innerHTML =
          "<strong>Резерв.</strong> Зарезервирован для: " + esc((k.reserved_for_label || "—").trim());
      } else if (resEl) {
        resEl.style.display = "none";
        resEl.innerHTML = "";
      }
      var ul = rowEl.querySelector(".lb-kit-suggest-list, .vsk-suggest-list");
      if (ul) ul.innerHTML = "";
      var initBd = null;
      var bdHid = rowEl.querySelector(".vsk-breakdown, .lb-kit-breakdown-hidden");
      if (bdHid && bdHid.value) {
        try {
          initBd = JSON.parse(bdHid.value);
        } catch (e) {
          initBd = null;
        }
      }
      renderBreakdownTable(rowEl, k, initBd);
      if (onPickExtra) onPickExtra(k, rowEl);
      if (rowEl._lbOnChange) rowEl._lbOnChange();
    }

    async function doSuggest() {
      var qEl = rowEl.querySelector(".lb-kit-search-q, .vsk-search-q");
      var q = qEl ? String(qEl.value || "").trim() : "";
      var url = typeof suggestUrl === "function" ? suggestUrl(q) : suggestUrl;
      if (!url) return;
      var data = await fetchJson(url);
      if (!data || data.aborted) return;
      var ul = rowEl.querySelector(".lb-kit-suggest-list, .vsk-suggest-list");
      if (!ul) return;
      ul.innerHTML = "";
      (data.kits || []).forEach(function (k) {
        var li = document.createElement("li");
        li.style.marginBottom = "8px";
        var b = document.createElement("button");
        b.type = "button";
        b.className = "secondary";
        var line = stockLineFn(k);
        if (k.missing_sale_price) line = "⚠️ " + line;
        b.textContent = line;
        b.addEventListener("click", function () {
          pickKit(k);
        });
        li.appendChild(b);
        ul.appendChild(li);
      });
    }

    var qEl = rowEl.querySelector(".lb-kit-search-q, .vsk-search-q");
    var findBtn = rowEl.querySelector(".lb-kit-find-btn, .vsk-find-btn");
    var timer = null;
    if (qEl) {
      qEl.addEventListener("input", function () {
        clearTimeout(timer);
        timer = setTimeout(doSuggest, 350);
      });
    }
    if (findBtn) {
      findBtn.addEventListener("click", function () {
        var qElClick = rowEl.querySelector(".lb-kit-search-q, .vsk-search-q");
        var qClick = qElClick ? String(qElClick.value || "").trim() : "";
        var urlClick = typeof suggestUrl === "function" ? suggestUrl(qClick) : suggestUrl;
        if (!urlClick) return;
        delete suggestCache[urlClick];
        doSuggest();
      });
    }
    // Старый HTML (галочка без радио) — заменить блок выбора на новый до обработчиков.
    var afterMigrate = rowEl.querySelector("[data-lb-kit-pick-after-selected]");
    if (afterMigrate && !rowEl.querySelector(".lb-kit-mode-radio")) {
      var ueOld = !!(entireCheckbox(rowEl) || {}).checked;
      var buOld = (simpleBlanksInput(rowEl) || {}).value || "";
      afterMigrate.innerHTML = modeAndPriceHtml({ useEntire: ueOld, blanksUsed: buOld });
    }
    rowEl.querySelectorAll(".lb-kit-mode-radio").forEach(function (r) {
      r.addEventListener("change", function () {
        if (!r.checked) return;
        rowEl.querySelectorAll(".lb-kit-mode-radio").forEach(function (x) {
          if (x !== r) x.checked = false;
        });
        syncEntireUi(rowEl);
        if (rowEl._lbOnChange) rowEl._lbOnChange();
      });
    });
    var ue = entireCheckbox(rowEl);
    if (ue) {
      ue.addEventListener("change", function () {
        var entireR = rowEl.querySelector('.lb-kit-mode-radio[data-mode="entire"]');
        var pieceR = rowEl.querySelector('.lb-kit-mode-radio[data-mode="piece"]');
        if (entireR && pieceR) {
          entireR.checked = !!ue.checked;
          pieceR.checked = !ue.checked;
        }
        syncEntireUi(rowEl);
        if (rowEl._lbOnChange) rowEl._lbOnChange();
      });
    }
    var simple = simpleBlanksInput(rowEl);
    if (simple) {
      simple.addEventListener("input", function () {
        if (rowEl._lbOnChange) rowEl._lbOnChange();
      });
      simple.addEventListener("change", function () {
        if (rowEl._lbOnChange) rowEl._lbOnChange();
      });
    }
    var afc = rowEl.querySelector(".lb-kit-amount-from-client");
    if (afc) {
      afc.addEventListener("input", function () {
        if (rowEl._lbOnChange) rowEl._lbOnChange();
      });
      afc.addEventListener("change", function () {
        if (rowEl._lbOnChange) rowEl._lbOnChange();
      });
    }
    var rm = rowEl.querySelector(".lb-kit-remove-row, .vsk-remove-row");
    if (rm) {
      rm.addEventListener("click", function () {
        rowEl.remove();
        if (o.wrapEl) renumberRows(o.wrapEl);
        if (rowEl._lbOnChange) rowEl._lbOnChange();
      });
    }
    syncEntireUi(rowEl);
    if (o.initialKit && o.initialKit.id) pickKit(o.initialKit);
  }

  function addStockKitRow(wrapEl, opts) {
    if (!wrapEl) return null;
    var proto = wrapEl.querySelector(".lb-kit-stock-row, .visit-stock-kit-row");
    var row;
    if (proto) {
      row = proto.cloneNode(true);
      row.removeAttribute("data-lb-kit-bound");
      row.querySelectorAll(".lb-kit-id, .vsk-kit-id, .vsk-breakdown, .lb-kit-breakdown-hidden").forEach(function (h) {
        h.value = "";
      });
      var q = row.querySelector(".lb-kit-search-q, .vsk-search-q");
      if (q) q.value = "";
      row.querySelectorAll(".lb-kit-suggest-list, .vsk-suggest-list").forEach(function (u) {
        u.innerHTML = "";
      });
      var box = row.querySelector(".lb-kit-selected-box, .vsk-selected-box");
      if (box) box.style.display = "none";
      var lineEl = row.querySelector(".lb-kit-selected-line, .vsk-selected-line");
      if (lineEl) lineEl.innerHTML = "";
      var resEl = row.querySelector(".lb-kit-selected-reserve, .vsk-selected-reserve");
      if (resEl) {
        resEl.style.display = "none";
        resEl.innerHTML = "";
      }
      var ue = row.querySelector(".lb-kit-use-entire, .vsk-use-entire");
      if (ue) ue.checked = false;
      var entireR = row.querySelector('.lb-kit-mode-radio[data-mode="entire"]');
      var pieceR = row.querySelector('.lb-kit-mode-radio[data-mode="piece"]');
      if (entireR && pieceR) {
        entireR.checked = false;
        pieceR.checked = true;
      }
      var bu = row.querySelector(".lb-kit-blanks-simple, .vsk-blanks-used");
      if (bu) {
        bu.value = "";
        bu.disabled = false;
      }
      var afcClr = row.querySelector(".lb-kit-amount-from-client");
      if (afcClr) afcClr.value = "";
      var calcClr = row.querySelector(".lb-kit-calc-price");
      if (calcClr) calcClr.textContent = "—";
      row._lbKitData = null;
      row._visitStockKit = null;
      var tbody = row.querySelector(".lb-kit-breakdown-wrap tbody");
      if (tbody) tbody.innerHTML = "";
    } else {
      var html = stockKitRowHtml({ index: wrapEl.querySelectorAll(".lb-kit-stock-row, .visit-stock-kit-row").length + 1, showRemove: true });
      wrapEl.insertAdjacentHTML("beforeend", html);
      row = wrapEl.lastElementChild;
    }
    wrapEl.appendChild(row);
    var o = Object.assign({}, opts || {}, { wrapEl: wrapEl });
    bindStockKitRow(row, o);
    renumberRows(wrapEl);
    return row;
  }

  function initStockKitWrap(wrapEl, opts) {
    if (!wrapEl) return;
    var initialLines = (opts && opts.initialLines) || [];
    var want = Math.max(1, initialLines.length);
    var rows = wrapEl.querySelectorAll(".lb-kit-stock-row, .visit-stock-kit-row");
    while (rows.length < want) {
      wrapEl.insertAdjacentHTML(
        "beforeend",
        stockKitRowHtml({ index: rows.length + 1, showRemove: rows.length > 0 })
      );
      rows = wrapEl.querySelectorAll(".lb-kit-stock-row, .visit-stock-kit-row");
    }
    rows.forEach(function (row, i) {
      var lineData = initialLines[i] || null;
      var rowOpts = Object.assign({}, opts || {}, {
        wrapEl: wrapEl,
        initialKit: lineData && lineData._kit_initial ? lineData._kit_initial : null,
      });
      if (lineData) {
        var hid = row.querySelector(".lb-kit-id, .vsk-kit-id");
        if (hid && lineData.kit_id) hid.value = String(lineData.kit_id);
        var ue = row.querySelector(".lb-kit-use-entire, .vsk-use-entire");
        if (ue) ue.checked = !!lineData.use_entire;
        var entireR = row.querySelector('.lb-kit-mode-radio[data-mode="entire"]');
        var pieceR = row.querySelector('.lb-kit-mode-radio[data-mode="piece"]');
        if (entireR && pieceR) {
          entireR.checked = !!lineData.use_entire;
          pieceR.checked = !lineData.use_entire;
        }
        var bu = row.querySelector(".lb-kit-blanks-simple, .vsk-blanks-used");
        if (bu && lineData.blanks_used) bu.value = String(lineData.blanks_used);
        var bdHid = row.querySelector(".vsk-breakdown, .lb-kit-breakdown-hidden");
        if (bdHid && lineData.breakdown) bdHid.value = JSON.stringify(lineData.breakdown);
      }
      bindStockKitRow(row, rowOpts);
    });
    renumberRows(wrapEl);
  }

  global.LbKitSuggest = { fetchJson: fetchJson };
  global.LbKitStockPick = {
    esc: esc,
    conditionLabel: conditionLabel,
    usedPctLabel: usedPctLabel,
    stockKitRowHtml: stockKitRowHtml,
    breakdownWrapHtml: breakdownWrapHtml,
    renderBreakdownTable: renderBreakdownTable,
    readBreakdown: readBreakdown,
    syncEntireUi: syncEntireUi,
    syncRowBreakdownHidden: syncRowBreakdownHidden,
    collectStockKitLines: collectStockKitLines,
    renumberRows: renumberRows,
    bindStockKitRow: bindStockKitRow,
    addStockKitRow: addStockKitRow,
    initStockKitWrap: initStockKitWrap,
    isEntireMode: isEntireMode,
    hasKeyedBreakdown: hasKeyedBreakdown,
    kitData: kitData,
  };
})(window);
