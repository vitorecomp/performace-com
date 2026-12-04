(function () {
  "use strict";

  var DEFAULT_COLORS = ["#0d7674", "#d97706", "#c81e1e", "#2563eb", "#059669", "#b45309"];
  var WARNING_NOTES = {
    not_saturated:
      "Ramp ended before the SUT reached saturation; throughput KPIs are lower bounds and must not be used to rank candidates.",
    loadgen_cpu_high: "Load generator CPU exceeded 75% in at least one stage.",
    errors_above_slo: "Error rate exceeded the configured SLO.",
    cpu_throttled: "SUT cgroup experienced CPU throttling during the run.",
    telemetry_incomplete: "One or more host telemetry samples were missing.",
    sut_restarted: "SUT container or process restarted during a unit.",
    oom_killed: "SUT was terminated by an out-of-memory (OOM) kill."
  };

  function esc(val) {
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function swatchSvg(color) {
    var safeColor = /^#[0-9a-fA-F]{3,8}$/.test(color || "") ? color : "#0d7674";
    return (
      '<svg class="swatch" viewBox="0 0 10 10" width="10" height="10" aria-hidden="true">' +
      '<rect width="10" height="10" rx="2" fill="' +
      esc(safeColor) +
      '"/></svg>'
    );
  }

  function fmtNum(val, decimals) {
    if (val === null || val === undefined || typeof val === "boolean") return "—";
    var n = Number(val);
    if (!Number.isFinite(n)) return "—";
    return n.toLocaleString("en-US", {
      minimumFractionDigits: decimals,
      maximumFractionDigits: decimals
    });
  }

  function fmtPct(rate, decimals) {
    if (rate === null || rate === undefined || typeof rate === "boolean") return "—";
    var n = Number(rate) * 100;
    if (!Number.isFinite(n)) return "—";
    return n.toFixed(decimals) + "%";
  }

  function fmtUsd(val, decimals) {
    if (val === null || val === undefined || typeof val === "boolean") return "—";
    var n = Number(val);
    if (!Number.isFinite(n)) return "—";
    return "$" + n.toFixed(decimals);
  }

  function getPreferredTheme() {
    try {
      var saved = window.localStorage.getItem("perfbench-theme");
      if (saved === "light" || saved === "dark") return saved;
    } catch (_err) {
      // ignore storage access issues
    }
    if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      return "dark";
    }
    return "light";
  }

  function applyTheme(theme, onThemeChange) {
    document.documentElement.setAttribute("data-theme", theme);
    var btn = document.getElementById("theme-toggle");
    if (btn) {
      btn.textContent = theme === "dark" ? "Light mode" : "Dark mode";
      btn.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
    }
    try {
      window.localStorage.setItem("perfbench-theme", theme);
    } catch (_err) {
      // ignore
    }
    if (typeof onThemeChange === "function") onThemeChange(theme);
  }

  function initCatalogFilter() {
    var input = document.getElementById("catalog-search");
    var grid = document.getElementById("catalog-grid");
    if (!input || !grid) return;
    var cards = Array.prototype.slice.call(grid.querySelectorAll(".bm-card"));
    var empty = document.getElementById("catalog-no-match");

    input.addEventListener("input", function () {
      var q = input.value.trim().toLowerCase();
      var shown = 0;
      cards.forEach(function (card) {
        var hay = (card.getAttribute("data-search") || "").toLowerCase();
        var match = !q || hay.indexOf(q) !== -1;
        card.classList.toggle("hidden", !match);
        if (match) shown += 1;
      });
      if (empty) empty.classList.toggle("hidden", shown > 0);
    });
  }

  function selectMedianTrial(resultEntry) {
    var trials = resultEntry && Array.isArray(resultEntry.trials) ? resultEntry.trials : [];
    if (!trials.length) return 1;
    var ranked = trials.map(function (item) {
      var tNum = Number(item.trial || 1);
      var kpis = item.kpis || {};
      var v = kpis.max_rps_within_slo;
      var valid = typeof v === "number" && Number.isFinite(v);
      return { missing: valid ? 0 : 1, val: valid ? Number(v) : 0, trial: tNum };
    });
    ranked.sort(function (a, b) {
      if (a.missing !== b.missing) return a.missing - b.missing;
      if (a.val !== b.val) return a.val - b.val;
      return a.trial - b.trial;
    });
    return ranked[Math.floor((ranked.length - 1) / 2)].trial;
  }

  function initBenchmarkPage() {
    var ctxEl = document.getElementById("bench-context");
    if (!ctxEl) return;
    var ctx = JSON.parse(ctxEl.textContent || "{}");
    if (!ctx.runs || !ctx.runs.length || !ctx.initialSummary) return;

    var state = {
      slug: ctx.slug,
      rootPrefix: ctx.rootPrefix || "../..",
      runId: ctx.initialSummary.run_id,
      summary: ctx.initialSummary,
      timeseries: null,
      scenarioName:
        ctx.initialSummary.scenarios && ctx.initialSummary.scenarios[0]
          ? ctx.initialSummary.scenarios[0].name
          : "",
      visibleCandidates: {},
      charts: []
    };

    function resetCandidateToggles(summary) {
      state.visibleCandidates = {};
      (summary.candidates || []).forEach(function (c) {
        if (c && c.name) state.visibleCandidates[c.name] = true;
      });
    }
    resetCandidateToggles(state.summary);

    function candidateMetaMap(summary) {
      var map = {};
      (summary.candidates || []).forEach(function (c, idx) {
        if (!c || !c.name) return;
        map[c.name] = {
          name: c.name,
          display_name: c.display_name || c.name,
          color: c.color || DEFAULT_COLORS[idx % DEFAULT_COLORS.length]
        };
      });
      return map;
    }

    function collectScopedWarnings(summary) {
      var meta = candidateMetaMap(summary);
      var byCode = {};
      (summary.scenarios || []).forEach(function (s) {
        var stitle = s.title || s.name || "scenario";
        var byWarn = {};
        (s.results || []).forEach(function (r) {
          var clabel = (meta[r.candidate] && meta[r.candidate].display_name) || r.candidate;
          var rv = r.validity || {};
          (rv.warnings || []).forEach(function (w) {
            if (!byWarn[w]) byWarn[w] = [];
            if (clabel && byWarn[w].indexOf(clabel) === -1) byWarn[w].push(clabel);
          });
        });
        Object.keys(byWarn).forEach(function (w) {
          if (!byCode[w]) byCode[w] = [];
          byCode[w].push({ scenario: stitle, candidates: byWarn[w] });
        });
      });

      var scoped = [];
      Object.keys(byCode).forEach(function (w) {
        byCode[w].forEach(function (entry) {
          var scope = entry.candidates.length
            ? entry.scenario + " (" + entry.candidates.join(", ") + ")"
            : entry.scenario;
          scoped.push({ scope: scope, code: w });
        });
      });

      var v = summary.validity || {};
      (v.warnings || []).forEach(function (w) {
        if (!byCode[w]) {
          scoped.push({ scope: "Run-level", code: w });
        }
      });
      return scoped;
    }

    function renderWarningsBanner() {
      var el = document.getElementById("warnings-banner");
      if (!el) return;
      var valid = !state.summary.validity || state.summary.validity.ok !== false;
      var warnings = collectScopedWarnings(state.summary);
      if (valid && !warnings.length) {
        el.className = "banner hidden";
        el.innerHTML = "";
        return;
      }
      el.className = valid ? "banner banner-warn" : "banner banner-danger";
      var items = warnings
        .map(function (entry) {
          var desc = WARNING_NOTES[entry.code] || "See run summary JSON for details.";
          return (
            "<li><strong>" +
            esc(entry.scope) +
            "</strong> — <code>" +
            esc(entry.code) +
            "</code>: " +
            esc(desc) +
            "</li>"
          );
        })
        .join("");
      var heading = valid
        ? "Scoped validity warnings"
        : "Run marked invalid";
      el.innerHTML =
        "<strong>" +
        esc(heading) +
        "</strong>" +
        (items ? "<ul>" + items + "</ul>" : "");
    }

    function renderCandidateToggles() {
      var wrap = document.getElementById("candidate-toggles");
      if (!wrap) return;
      var meta = candidateMetaMap(state.summary);
      wrap.innerHTML = (state.summary.candidates || [])
        .map(function (c) {
          var m = meta[c.name];
          var checked = state.visibleCandidates[c.name] ? " checked" : "";
          return (
            '<label class="cand-toggle">' +
            '<input type="checkbox" data-candidate="' +
            esc(c.name) +
            '"' +
            checked +
            ">" +
            swatchSvg(m.color) +
            "<span>" +
            esc(m.display_name) +
            "</span>" +
            "</label>"
          );
        })
        .join("");
      wrap.querySelectorAll("input[data-candidate]").forEach(function (cb) {
        cb.addEventListener("change", function () {
          var cname = cb.getAttribute("data-candidate");
          state.visibleCandidates[cname] = cb.checked;
          renderCharts();
          renderStageTable();
        });
      });
    }

    function renderVerdictCards() {
      var wrap = document.getElementById("verdict-cards");
      if (!wrap) return;
      var meta = candidateMetaMap(state.summary);
      var trials = Number((state.summary.config && state.summary.config.trials) || 1);
      var trialNote =
        trials === 1
          ? "1 trial (measures no run-to-run variation)"
          : trials + " trials (median shown)";

      wrap.innerHTML = (state.summary.scenarios || [])
        .map(function (scen) {
          var v = scen.verdict || {};
          var noteText = String(v.note || "").trim();
          var noteLower = noteText.toLowerCase();
          var hasTrialPhrase =
            noteLower.indexOf("1 trial") !== -1 ||
            noteLower.indexOf("single trial") !== -1 ||
            noteLower.indexOf("run-to-run variation") !== -1 ||
            noteLower.indexOf(trials + " trials") !== -1;
          var badgeHtml = "";
          var sentence = "";
          if (v.conclusive && v.leader) {
            var leaderLabel = (meta[v.leader] && meta[v.leader].display_name) || v.leader;
            badgeHtml = '<span class="badge badge-ok">Conclusive</span>';
            sentence =
              esc(leaderLabel) +
              " faster by " +
              esc(fmtNum(v.margin_pct, 1)) +
              "% on max RPS within SLO." +
              (noteText ? " " + esc(noteText) : "");
          } else {
            badgeHtml = '<span class="badge badge-warn">Inconclusive</span>';
            var cleanedNote = noteText.replace(/^inconclusive[:\s—-]+/i, "").trim();
            sentence = esc(cleanedNote || "Criteria for a conclusive verdict were not met.");
          }
          var fullSentence = hasTrialPhrase ? sentence : sentence + " · " + esc(trialNote);
          var kpiItems = (scen.results || [])
            .map(function (res) {
              var m = meta[res.candidate] || { display_name: res.candidate, color: "#0d7674" };
              var k = res.kpis || {};
              var sp = res.spread && res.spread.max_rps_within_slo;
              var spText =
                sp && sp.min !== undefined && sp.max !== undefined && sp.min !== sp.max
                  ? '<div class="muted">' +
                    esc(fmtNum(sp.min, 0)) +
                    "–" +
                    esc(fmtNum(sp.max, 0)) +
                    " range</div>"
                  : "";
              return (
                '<div class="kpi-item">' +
                '<div class="kpi-item-name">' +
                swatchSvg(m.color) +
                esc(m.display_name) +
                "</div>" +
                '<div class="kpi-item-val">' +
                esc(fmtNum(k.max_rps_within_slo, 0)) +
                ' <span class="muted">req/s</span></div>' +
                spText +
                "</div>"
              );
            })
            .join("");

          var scenWarns = [];
          (scen.results || []).forEach(function (r) {
            var rv = r.validity || {};
            var clabel = (meta[r.candidate] && meta[r.candidate].display_name) || r.candidate;
            (rv.warnings || []).forEach(function (w) {
              scenWarns.push(w + " (" + clabel + ")");
            });
          });
          var warnBadges = scenWarns
            .map(function (label) {
              return '<span class="badge badge-warn">' + esc(label) + "</span>";
            })
            .join(" ");

          return (
            '<article class="card verdict-card">' +
            '<div class="verdict-card-top">' +
            "<strong>" +
            esc(scen.title || scen.name) +
            "</strong>" +
            '<div class="tag-row m-0">' +
            badgeHtml +
            (warnBadges ? " " + warnBadges : "") +
            "</div>" +
            "</div>" +
            '<p class="muted m-0">' +
            fullSentence +
            "</p>" +
            '<div class="kpi-strip">' +
            kpiItems +
            "</div>" +
            "</article>"
          );
        })
        .join("");
    }

    function renderScenarioTabs() {
      var wrap = document.getElementById("scenario-tabs");
      if (!wrap) return;
      var scenarios = state.summary.scenarios || [];
      if (
        !scenarios.some(function (s) {
          return s.name === state.scenarioName;
        })
      ) {
        state.scenarioName = scenarios[0] ? scenarios[0].name : "";
      }
      wrap.innerHTML = scenarios
        .map(function (s) {
          var selected = s.name === state.scenarioName ? "true" : "false";
          return (
            '<button type="button" class="tab-btn" role="tab" aria-selected="' +
            selected +
            '" data-scenario="' +
            esc(s.name) +
            '">' +
            esc(s.title || s.name) +
            "</button>"
          );
        })
        .join("");
      var btns = Array.prototype.slice.call(wrap.querySelectorAll(".tab-btn"));
      btns.forEach(function (btn, idx) {
        btn.addEventListener("click", function () {
          state.scenarioName = btn.getAttribute("data-scenario");
          renderScenarioTabs();
          renderCharts();
          renderStageTable();
        });
        btn.addEventListener("keydown", function (ev) {
          if (ev.key === "ArrowRight" || ev.key === "ArrowLeft") {
            ev.preventDefault();
            var next = ev.key === "ArrowRight" ? (idx + 1) % btns.length : (idx - 1 + btns.length) % btns.length;
            btns[next].focus();
            btns[next].click();
          }
        });
      });
    }

    function getActiveScenario() {
      return (state.summary.scenarios || []).find(function (s) {
        return s.name === state.scenarioName;
      });
    }

    function renderStageTable() {
      var wrap = document.getElementById("stage-table-wrap");
      if (!wrap) return;
      var scen = getActiveScenario();
      if (!scen) {
        wrap.innerHTML = '<p class="muted">No scenario data.</p>';
        return;
      }
      var meta = candidateMetaMap(state.summary);
      var rowsHtml = "";
      (scen.results || []).forEach(function (res) {
        if (!state.visibleCandidates[res.candidate]) return;
        var m = meta[res.candidate] || { display_name: res.candidate, color: "#0d7674" };
        (res.stages || []).forEach(function (st) {
          var lat = st.latency_ms || {};
          var sloBadge = st.meets_slo
            ? '<span class="badge badge-ok">yes</span>'
            : '<span class="badge badge-danger">no</span>';
          var lgBadge = st.loadgen_limited
            ? '<span class="badge badge-warn">limited</span>'
            : "no";
          rowsHtml +=
            "<tr>" +
            "<td>" +
            swatchSvg(m.color) +
            " " +
            esc(m.display_name) +
            "</td>" +
            '<td class="num">' +
            esc(st.stage) +
            "</td>" +
            '<td class="num">' +
            esc(fmtNum(st.clients, 0)) +
            "</td>" +
            '<td class="num">' +
            esc(fmtNum(st.offered_rps, 0)) +
            "</td>" +
            '<td class="num"><strong>' +
            esc(fmtNum(st.rps, 0)) +
            "</strong></td>" +
            '<td class="num">' +
            esc(fmtPct(st.error_rate, 3)) +
            "</td>" +
            '<td class="num">' +
            esc(fmtNum(lat.p50, 2)) +
            "</td>" +
            '<td class="num">' +
            esc(fmtNum(lat.p95, 2)) +
            "</td>" +
            '<td class="num">' +
            esc(fmtNum(lat.p99, 2)) +
            "</td>" +
            '<td class="num">' +
            esc(fmtNum(st.sut_cpu_pct, 1)) +
            "%</td>" +
            '<td class="num">' +
            esc(fmtNum(st.loadgen_cpu_pct, 1)) +
            "%</td>" +
            '<td class="num">' +
            esc(fmtNum(st.sut_mem_mb, 1)) +
            "</td>" +
            "<td>" +
            sloBadge +
            "</td>" +
            "<td>" +
            lgBadge +
            "</td>" +
            "</tr>";
        });
      });

      if (!rowsHtml) {
        rowsHtml = '<tr><td colspan="14" class="empty-cell">Select at least one candidate above.</td></tr>';
      }

      wrap.innerHTML =
        '<div class="table-wrap"><table><thead><tr>' +
        "<th>Candidate</th><th>Stage</th><th class=\"num\">Clients</th><th class=\"num\">Offered RPS</th>" +
        "<th class=\"num\">Measured RPS</th><th class=\"num\">Error Rate</th><th class=\"num\">p50 ms</th>" +
        "<th class=\"num\">p95 ms</th><th class=\"num\">p99 ms</th><th class=\"num\">SUT CPU</th>" +
        "<th class=\"num\">Loadgen CPU</th><th class=\"num\">Mem MB</th><th>SLO</th><th>LG Limited</th>" +
        "</tr></thead><tbody>" +
        rowsHtml +
        "</tbody></table></div>";
    }

    function renderEnvironmentPanel() {
      var el = document.getElementById("env-cost-panel");
      if (!el) return;
      var env = state.summary.environment || {};
      var hosts = env.hosts || {};
      var pricing = state.summary.pricing || {};
      var rates = pricing.sut_usd_per_hour || {};
      var hostRows = ["sut", "loadgen", "dependency"]
        .filter(function (role) {
          return hosts[role] && Object.keys(hosts[role]).length > 0;
        })
        .map(function (role) {
          var h = hosts[role];
          return (
            "<tr>" +
            "<td><strong>" +
            esc(role) +
            "</strong></td>" +
            '<td class="mono">' +
            esc(h.machine_type || "—") +
            "</td>" +
            '<td class="num">' +
            esc(h.vcpus || "—") +
            "</td>" +
            '<td class="num">' +
            esc(fmtNum(h.memory_mb, 0)) +
            " MB</td>" +
            "<td>" +
            esc(h.cpu_model || "—") +
            "</td>" +
            '<td class="mono">' +
            esc(h.kernel || "—") +
            "</td>" +
            "<td>" +
            esc(h.container_runtime || "—") +
            "</td>" +
            "</tr>"
          );
        })
        .join("");

      el.innerHTML =
        '<p class="muted mt-0">' +
        "Run <span class=\"mono\">" +
        esc(state.summary.run_id) +
        "</span> · Provider: <strong>" +
        esc(env.provider || "—") +
        "</strong> · Region: <strong>" +
        esc(env.region || "—") +
        "</strong> (" +
        esc(env.zone || "—") +
        ") · Provisioning: <strong>" +
        esc(env.provisioning || "—") +
        "</strong> · Epochs: <strong>" +
        esc(env.epochs || 1) +
        "</strong> · Preemptions: <strong>" +
        esc(env.preemptions || 0) +
        "</strong></p>" +
        '<div class="table-wrap"><table><thead><tr>' +
        "<th>Role</th><th>Machine</th><th class=\"num\">vCPUs</th><th class=\"num\">Memory</th><th>CPU Model</th><th>Kernel</th><th>Runtime</th>" +
        "</tr></thead><tbody>" +
        hostRows +
        "</tbody></table></div>" +
        '<p class="muted mt-sm">' +
        "SUT hourly list price: On-Demand <strong>" +
        esc(fmtUsd(rates.on_demand, 4)) +
        "/hr</strong> · Spot <strong>" +
        esc(fmtUsd(rates.spot, 4)) +
        "/hr</strong> · Est. run compute cost: <strong>" +
        esc(fmtUsd(pricing.run_cost_estimate_usd, 4)) +
        "</strong> (" +
        esc(pricing.basis || "compute list price") +
        ") · Snapshot: <span class=\"mono\">" +
        esc(pricing.snapshot || "—") +
        "</span></p>";
    }

    function disposeCharts() {
      if (window.echarts) {
        window.echarts.disconnect("perfbench-sync");
      }
      state.charts.forEach(function (ch) {
        if (ch && !ch.isDisposed()) ch.dispose();
      });
      state.charts = [];
    }

    function extractMedianSeriesForScenario() {
      var scen = getActiveScenario();
      if (!scen || !state.timeseries || !Array.isArray(state.timeseries.series)) return [];
      var meta = candidateMetaMap(state.summary);
      var out = [];
      (scen.results || []).forEach(function (res) {
        if (!state.visibleCandidates[res.candidate]) return;
        var targetTrial = selectMedianTrial(res);
        var match = state.timeseries.series.find(function (s) {
          return (
            s.scenario === scen.name &&
            s.candidate === res.candidate &&
            Number(s.trial || 1) === targetTrial
          );
        });
        if (!match) {
          match = state.timeseries.series.find(function (s) {
            return s.scenario === scen.name && s.candidate === res.candidate;
          });
        }
        if (match) {
          out.push({ meta: meta[res.candidate] || { display_name: res.candidate, color: "#0d7674" }, data: match });
        }
      });
      return out;
    }

    function chartThemeTokens() {
      var dark = document.documentElement.getAttribute("data-theme") === "dark";
      return {
        text: dark ? "#e6edf3" : "#111827",
        muted: dark ? "#9ba5b4" : "#4b5563",
        grid: dark ? "#232a34" : "#e5eaf0",
        axis: dark ? "#4b5563" : "#cbd5e1",
        tooltipBg: dark ? "#1b222c" : "#ffffff",
        tooltipBorder: dark ? "#30363d" : "#d5dce4",
        sloLine: dark ? "#f87171" : "#dc2626"
      };
    }

    function renderCharts() {
      disposeCharts();
      if (!window.echarts) return;
      var entries = extractMedianSeriesForScenario();
      var tokens = chartThemeTokens();
      var scen = getActiveScenario();
      var sloP99 =
        scen && scen.load && scen.load.slo && typeof scen.load.slo.p99_ms === "number"
          ? scen.load.slo.p99_ms
          : null;

      var xAxisBase = entries.length && Array.isArray(entries[0].data.t) ? entries[0].data.t : [];
      var xLabels = xAxisBase.map(function (t, idx) {
        var cl = entries[0].data.clients && entries[0].data.clients[idx];
        return cl ? t + "s (" + cl + "c)" : t + "s";
      });

      function makeOption(yTitle, seriesDefs, opts) {
        opts = opts || {};
        var legendData = seriesDefs.map(function (s) {
          return s.name;
        });
        return {
          animation: false,
          color: seriesDefs.map(function (s) {
            return s.color;
          }),
          tooltip: {
            trigger: "axis",
            renderMode: "richText",
            backgroundColor: tokens.tooltipBg,
            borderColor: tokens.tooltipBorder,
            textStyle: { color: tokens.text, fontSize: 12 },
            axisPointer: { type: "cross", label: { backgroundColor: tokens.muted } }
          },
          legend: {
            top: 0,
            left: 0,
            type: "scroll",
            data: legendData,
            textStyle: { color: tokens.muted, fontSize: 11 }
          },
          grid: { left: 64, right: 16, top: 38, bottom: 32 },
          xAxis: {
            type: "category",
            data: xLabels,
            boundaryGap: false,
            axisLine: { lineStyle: { color: tokens.axis } },
            axisLabel: { color: tokens.muted, fontSize: 11 },
            splitLine: { show: false }
          },
          yAxis: {
            type: "value",
            name: yTitle,
            nameLocation: "middle",
            nameGap: 46,
            max: opts.yMax !== undefined ? opts.yMax : null,
            nameTextStyle: { color: tokens.muted, fontSize: 11 },
            axisLabel: { color: tokens.muted, fontSize: 11 },
            splitLine: { lineStyle: { color: tokens.grid } }
          },
          series: seriesDefs.map(function (s) {
            var item = {
              name: s.name,
              type: "line",
              data: s.values,
              showSymbol: false,
              smooth: false,
              lineStyle: { width: s.width || 2.2, type: s.dashed ? "dashed" : "solid", color: s.color },
              itemStyle: { color: s.color }
            };
            if (s.markLine) item.markLine = s.markLine;
            return item;
          })
        };
      }

      var rpsSeries = entries.map(function (e) {
        return { name: e.meta.display_name, color: e.meta.color, values: e.data.rps || [] };
      });
      var latSeries = [];
      var latMax = 0;
      entries.forEach(function (e) {
        var lat = e.data.latency_ms || {};
        (lat.p99 || []).forEach(function (v) {
          if (typeof v === "number" && Number.isFinite(v) && v > latMax) latMax = v;
        });
        (lat.p50 || []).forEach(function (v) {
          if (typeof v === "number" && Number.isFinite(v) && v > latMax) latMax = v;
        });
      });
      var showSloLine = sloP99 !== null && (latMax === 0 || sloP99 <= latMax * 2.5);
      var latYMax = showSloLine ? Math.ceil(Math.max(latMax, sloP99 * 1.1) / 10) * 10 : null;
      var latSubEl = document.getElementById("chart-latency-sub");
      if (latSubEl) {
        if (sloP99 !== null && !showSloLine) {
          latSubEl.textContent = "Solid: p99 · Dashed: p50 · SLO " + sloP99 + " ms (above chart)";
        } else if (sloP99 !== null) {
          latSubEl.textContent = "Solid: p99 · Dashed: p50 · Red: SLO " + sloP99 + " ms";
        } else {
          latSubEl.textContent = "Solid: p99 · Dashed: p50";
        }
      }
      entries.forEach(function (e, idx) {
        var lat = e.data.latency_ms || {};
        var p99Def = {
          name: e.meta.display_name + " p99",
          color: e.meta.color,
          values: lat.p99 || []
        };
        if (idx === 0 && showSloLine) {
          p99Def.markLine = {
            silent: true,
            symbol: "none",
            lineStyle: { color: tokens.sloLine, type: "dashed", width: 1.3 },
            label: { position: "insideEndTop", formatter: "SLO " + sloP99 + " ms", color: tokens.sloLine, fontSize: 10 },
            data: [{ yAxis: sloP99 }]
          };
        }
        latSeries.push(p99Def);
        latSeries.push({
          name: e.meta.display_name + " p50",
          color: e.meta.color,
          values: lat.p50 || [],
          dashed: true,
          width: 1.5
        });
      });
      var cpuSeries = entries.map(function (e) {
        var cpu = e.data.sut_cpu_pct || {};
        return { name: e.meta.display_name, color: e.meta.color, values: cpu.total || [] };
      });
      var memSeries = entries.map(function (e) {
        var mem = e.data.sut_mem_mb || {};
        return { name: e.meta.display_name, color: e.meta.color, values: mem.working_set || [] };
      });

      var specs = [
        ["chart-rps", makeOption("req/s", rpsSeries)],
        ["chart-latency", makeOption("ms", latSeries, latYMax !== null ? { yMax: latYMax } : {})],
        ["chart-cpu", makeOption("%", cpuSeries, { yMax: 100 })],
        ["chart-memory", makeOption("MB", memSeries)]
      ];

      specs.forEach(function (pair) {
        var dom = document.getElementById(pair[0]);
        if (!dom) return;
        var chart = window.echarts.init(dom, null, { renderer: "canvas" });
        chart.setOption(pair[1]);
        chart.group = "perfbench-sync";
        state.charts.push(chart);
      });
      window.echarts.connect("perfbench-sync");
    }

    function loadRun(runId) {
      var base = state.rootPrefix + "/data/" + encodeURIComponent(state.slug) + "/" + encodeURIComponent(runId);
      var sumPromise =
        runId === state.summary.run_id
          ? Promise.resolve(state.summary)
          : fetch(base + "/summary.json").then(function (r) {
              if (!r.ok) throw new Error("Failed to load summary.json");
              return r.json();
            });
      var tsPromise = fetch(base + "/timeseries.json").then(function (r) {
        if (!r.ok) throw new Error("Failed to load timeseries.json");
        return r.json();
      });
      Promise.all([sumPromise, tsPromise])
        .then(function (pair) {
          state.runId = runId;
          state.summary = pair[0];
          state.timeseries = pair[1];
          resetCandidateToggles(state.summary);
          renderWarningsBanner();
          renderVerdictCards();
          renderCandidateToggles();
          renderScenarioTabs();
          renderStageTable();
          renderEnvironmentPanel();
          renderCharts();
        })
        .catch(function (err) {
          var warn = document.getElementById("warnings-banner");
          if (warn) {
            warn.className = "banner banner-danger";
            warn.textContent = "Unable to load run data: " + (err && err.message ? err.message : String(err));
          }
        });
    }

    var picker = document.getElementById("run-picker");
    if (picker) {
      picker.addEventListener("change", function () {
        loadRun(picker.value);
      });
    }

    window.addEventListener("resize", function () {
      state.charts.forEach(function (ch) {
        if (ch && !ch.isDisposed()) ch.resize();
      });
    });

    // Initial synchronous render of non-chart panels, then load timeseries for charts
    renderWarningsBanner();
    renderVerdictCards();
    renderCandidateToggles();
    renderScenarioTabs();
    renderStageTable();
    renderEnvironmentPanel();
    loadRun(state.runId);

    return function onThemeChange() {
      if (state.timeseries) renderCharts();
    };
  }

  document.addEventListener("DOMContentLoaded", function () {
    initCatalogFilter();
    var chartThemeHook = initBenchmarkPage();
    var current = getPreferredTheme();
    applyTheme(current, chartThemeHook);
    var toggle = document.getElementById("theme-toggle");
    if (toggle) {
      toggle.addEventListener("click", function () {
        var next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
        applyTheme(next, chartThemeHook);
      });
    }
  });
})();
