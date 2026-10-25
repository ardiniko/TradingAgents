/*
  T4.6 ticker deep-dive chart. Deferred, same-origin, no inline code (CSP: script-src 'self').
  Reads #td-chart[data-src] (JSON from the dashboard server: daily bars + decision markers), draws a
  TradingView lightweight-charts candlestick chart with a volume strip and rating-coloured decision
  markers. Every string from the data (rating, thesis) goes into the DOM through textContent only.
  Without this script, or when it fails, the server-rendered table of the last 30 bars stays visible.
*/
(function () {
  "use strict";

  var host = document.getElementById("td-chart");
  if (!host) return;

  var box = host.parentElement;
  var stateEl = document.getElementById("td-chart-state");
  var DAY = 86400000;

  function css(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  function fail(message) {
    host.setAttribute("data-state", "error");
    if (stateEl) {
      stateEl.className = "notice tone-warn td-chart-state";
      stateEl.textContent = message;
      stateEl.hidden = false;
    }
  }

  function toneColor(tone) {
    return css("--" + (["pos", "warn", "neg", "info"].indexOf(tone) >= 0 ? tone : "mute"), "#7d8b9b");
  }

  function markerFor(m) {
    var color = toneColor(m.tone);
    if (m.tone === "pos") return { time: m.time, position: "belowBar", color: color, shape: "arrowUp", size: 1.4 };
    if (m.tone === "neg") return { time: m.time, position: "aboveBar", color: color, shape: "arrowDown", size: 1.4 };
    return { time: m.time, position: "belowBar", color: color, shape: "circle", size: 1.2 };
  }

  function fmt(n) {
    return typeof n === "number" && isFinite(n)
      ? n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "-";
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function buildTip() {
    var tip = el("div", "td-tip");
    tip.hidden = true;
    tip.setAttribute("role", "tooltip");
    box.appendChild(tip);
    return tip;
  }

  function fillTip(tip, bar, calls) {
    tip.textContent = "";
    tip.appendChild(el("div", "td-tip-date", bar.time));
    var grid = el("dl", "td-tip-ohlc");
    [["O", bar.open], ["H", bar.high], ["L", bar.low], ["C", bar.close]].forEach(function (pair) {
      grid.appendChild(el("dt", "", pair[0]));
      grid.appendChild(el("dd", "", fmt(pair[1])));
    });
    tip.appendChild(grid);
    var tone = "";
    calls.forEach(function (call) {
      var row = el("div", "td-tip-call");
      row.appendChild(el("span", "badge tone-" + (call.tone || "mute"), call.rating || "no call"));
      if (call.date && call.date !== bar.time) row.appendChild(el("span", "td-tip-date", " decided " + call.date));
      row.appendChild(el("p", "td-tip-thesis", call.thesis || "No thesis recorded."));
      tip.appendChild(row);
      tone = tone || call.tone;
    });
    tip.className = "td-tip" + (tone ? " tone-" + tone : "");
  }

  function draw(data) {
    var L = window.LightweightCharts;
    if (!L || !L.createChart) return fail("The chart library did not load. The table shows the latest bars.");
    var text = css("--text-dim", "#8392a4");
    var line = css("--line", "#1d2631");
    var pos = css("--pos", "#3fcf8e");
    var neg = css("--neg", "#f0636b");
    var chart = L.createChart(host, {
      autoSize: true,
      // The built-in logo injects a <style> element, which the CSP forbids. The page credits
      // TradingView with a plain link in the card footer instead (see ticker_detail.html).
      layout: {
        attributionLogo: false,
        background: { type: "solid", color: css("--ink", "#090c11") }, textColor: text,
        fontFamily: css("--font-num", "monospace"), fontSize: 11
      },
      grid: { vertLines: { color: line }, horzLines: { color: line } },
      rightPriceScale: { borderColor: css("--line-strong", "#2a3644"), scaleMargins: { top: 0.08, bottom: 0.16 } },
      timeScale: { borderColor: css("--line-strong", "#2a3644"), rightOffset: 4 },
      crosshair: { mode: L.CrosshairMode ? L.CrosshairMode.Normal : 0 }
    });
    var candles = chart.addSeries(L.CandlestickSeries, {
      upColor: pos, downColor: neg, borderUpColor: pos, borderDownColor: neg, wickUpColor: pos, wickDownColor: neg
    });
    candles.setData(data.bars.map(function (b) {
      return { time: b.time, open: b.open, high: b.high, low: b.low, close: b.close };
    }));
    var volume = chart.addSeries(L.HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
    chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.88, bottom: 0 } });
    volume.setData(data.bars.map(function (b) {
      return { time: b.time, value: b.volume, color: (b.close >= b.open ? pos : neg) + "55" };
    }));

    var markers = (data.markers || []).map(markerFor);
    if (L.createSeriesMarkers) L.createSeriesMarkers(candles, markers);
    var byTime = {};
    (data.markers || []).forEach(function (m) { (byTime[m.time] = byTime[m.time] || []).push(m); });
    var barByTime = {};
    data.bars.forEach(function (b) { barByTime[b.time] = b; });

    var tip = buildTip();
    chart.subscribeCrosshairMove(function (param) {
      var t = param && param.time;
      var bar = t && barByTime[t];
      if (!bar || !param.point || param.point.x < 0 || param.point.y < 0) { tip.hidden = true; return; }
      fillTip(tip, bar, byTime[t] || []);
      tip.hidden = false;
      var w = tip.offsetWidth, h = tip.offsetHeight;
      var x = param.point.x + 16, y = param.point.y + 16;
      if (x + w > box.clientWidth - 8) x = param.point.x - w - 16;
      if (y + h > box.clientHeight - 8) y = box.clientHeight - h - 8;
      tip.style.left = Math.max(8, x) + "px";
      tip.style.top = Math.max(8, y) + "px";
    });

    var buttons = document.querySelectorAll(".td-range");
    var last = data.bars[data.bars.length - 1].time;
    function setRange(btn) {
      var span = btn.getAttribute("data-range");
      if (span === "all") {
        chart.timeScale().fitContent();
      } else {
        var from = new Date(Date.parse(last + "T00:00:00Z") - parseInt(span, 10) * DAY).toISOString().slice(0, 10);
        chart.timeScale().setVisibleRange({ from: from, to: last });
      }
      Array.prototype.forEach.call(buttons, function (b) {
        var on = b === btn;
        b.classList.toggle("is-on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      });
    }
    Array.prototype.forEach.call(buttons, function (b) {
      b.addEventListener("click", function () { setRange(b); });
    });
    var ranges = document.getElementById("td-ranges");
    if (ranges) ranges.hidden = false;
    var hint = document.getElementById("td-foot-js");
    if (hint) hint.hidden = false;

    chart.timeScale().fitContent();
    if (stateEl) stateEl.hidden = true;
    box.classList.add("is-ready");
    host.setAttribute("data-state", "ready");
    host.setAttribute("data-bars", String(data.bars.length));
    host.setAttribute("data-markers", String(markers.length));
  }

  if (host.getAttribute("data-state") === "error") return;   // the server already explained why

  if (stateEl) {
    stateEl.className = "notice tone-info td-chart-state";
    stateEl.textContent = "Loading chart";
    stateEl.hidden = false;
  }

  var ERROR_TEXT = {
    rate_limited: "Price source is rate limiting — try again in a minute",
    network: "Couldn't reach the price source",
    no_data: "No price history for this symbol",
    invalid_symbol: "Not a valid symbol",
    unavailable: "Prices unavailable"
  };

  function errorText(category) {
    return Object.prototype.hasOwnProperty.call(ERROR_TEXT, category) ? ERROR_TEXT[category] : ERROR_TEXT.unavailable;
  }

  function showStale() {
    var note = document.getElementById("td-stale");
    if (!note) return;
    note.textContent = "Showing cached prices (source unavailable)";
    note.hidden = false;
    var server = document.getElementById("td-stale-server");
    if (server) server.hidden = true;   // the JS notice replaces the server-rendered one
  }

  fetch(host.getAttribute("data-src"), { credentials: "same-origin", headers: { Accept: "application/json" } })
    .then(function (res) {
      // 404 (invalid symbol) still carries a JSON body with the error category
      return res.json().catch(function () { return null; }).then(function (body) {
        if (!res.ok && !(body && body.error)) throw new Error("HTTP " + res.status);
        return body;
      });
    })
    .then(function (data) {
      if (!data || !Array.isArray(data.bars) || data.bars.length === 0) {
        return fail(errorText(data && data.error));
      }
      if (data.stale) showStale();
      draw(data);
    })
    .catch(function () {
      fail("The chart could not load its data. Reload to try again.");
    });
})();
