const fmt = (n) => Number(n).toLocaleString();
    const queryHistory = [];

    function showToast(msg) {
      const t = document.getElementById("toast");
      t.textContent = msg;
      t.classList.add("show");
      clearTimeout(showToast._timer);
      showToast._timer = setTimeout(() => t.classList.remove("show"), 1800);
    }

    function animateNumber(el, target, suffix = "") {
      const start = 0;
      const duration = 360;
      const t0 = performance.now();
      function frame(now) {
        const p = Math.min((now - t0) / duration, 1);
        const eased = 1 - Math.pow(1 - p, 3);
        const current = Math.round(start + (target - start) * eased);
        el.textContent = fmt(current) + suffix;
        if (p < 1) requestAnimationFrame(frame);
      }
      requestAnimationFrame(frame);
    }

    function pushHistory(endpoint, status, ms, ok) {
      queryHistory.unshift({ endpoint, status, ms, ok });
      if (queryHistory.length > 5) queryHistory.pop();
      const body = document.getElementById("history-body");
      body.innerHTML = "";
      for (const h of queryHistory) {
        const tr = document.createElement("tr");
        const tdEp = document.createElement("td");
        tdEp.className = "mono";
        tdEp.textContent = h.endpoint;
        const tdSt = document.createElement("td");
        const badge = document.createElement("span");
        badge.className = "badge " + (h.status === 200 ? "badge-ok" : h.status === 403 ? "badge-warn" : "badge-err");
        badge.textContent = h.status === 403 ? "403 Suppressed" : "HTTP " + h.status;
        tdSt.appendChild(badge);
        const tdMs = document.createElement("td");
        tdMs.className = "num";
        tdMs.textContent = h.ms + " ms";
        tr.append(tdEp, tdSt, tdMs);
        body.appendChild(tr);
      }
    }

    function renderBox(el, state, primary, badgeText, endpoint, ms) {
      el.className = "result-box " + state;
      el.innerHTML = "";

      const top = document.createElement("div");
      top.className = "result-top";
      const left = document.createElement("span");
      left.className = state === "ok" ? "result-num" : "";
      left.textContent = primary;
      const badge = document.createElement("span");
      badge.className = "badge " + (state === "ok" ? "badge-ok" : state === "suppressed" ? "badge-warn" : state === "error" ? "badge-err" : "badge-neutral");
      badge.textContent = badgeText;
      top.append(left, badge);
      el.appendChild(top);

      if (endpoint) {
        const bottom = document.createElement("div");
        bottom.className = "result-bottom";
        const meta = document.createElement("span");
        meta.className = "mono";
        meta.textContent = (ms !== undefined ? ms + " ms · " : "") + endpoint;
        const copy = document.createElement("button");
        copy.type = "button";
        copy.className = "copy-btn";
        copy.textContent = "Copy URL";
        copy.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(window.location.origin + endpoint);
            showToast("Copied API URL to clipboard");
          } catch {
            showToast(endpoint);
          }
        });
        bottom.append(meta, copy);
        el.appendChild(bottom);
      }
    }

    async function queryCount(endpoint, el, btn) {
      if (btn) btn.disabled = true;
      renderBox(el, "", "Running query…", "Loading");
      const t0 = performance.now();
      try {
        const res = await fetch(endpoint);
        const ms = Math.round(performance.now() - t0);
        pushHistory(endpoint, res.status, ms, res.ok);
        if (res.status === 403) {
          renderBox(el, "suppressed", "Suppressed (< 10 patients)", "HTTP 403", endpoint, ms);
          return;
        }
        if (!res.ok) {
          renderBox(el, "error", "Query failed", "HTTP " + res.status, endpoint, ms);
          return;
        }
        const data = await res.json();
        const privacyNote = data.privacy && data.privacy.bucketed
          ? "HTTP 200 · " + data.privacy.mode + " (bucketed ×" + data.privacy.bucket_size + ")"
          : "HTTP 200";
        renderBox(el, "ok", fmt(data.count) + " patients", privacyNote, endpoint, ms);
      } catch {
        renderBox(el, "error", "Network error", "Offline", endpoint);
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    async function loadHero() {
      const countEl = document.getElementById("hero-count");
      const badgeEl = document.getElementById("hero-badge");
      const metaEl = document.getElementById("hero-meta");
      const btn = document.getElementById("hero-refresh");
      btn.disabled = true;
      countEl.className = "big-count";
      countEl.textContent = "…";
      badgeEl.className = "badge badge-neutral";
      badgeEl.textContent = "Querying…";
      const t0 = performance.now();
      const endpoint = "/research/t2d-metformin-hba1c";
      try {
        const res = await fetch(endpoint);
        const ms = Math.round(performance.now() - t0);
        pushHistory(endpoint, res.status, ms, res.ok);
        metaEl.textContent = ms + " ms · " + endpoint;
        if (res.status === 403) {
          countEl.className = "big-count suppressed";
          countEl.textContent = "Suppressed (< 10 patients)";
          badgeEl.className = "badge badge-warn";
          badgeEl.textContent = "HTTP 403";
          return;
        }
        if (!res.ok) {
          countEl.className = "big-count suppressed";
          countEl.textContent = "Unavailable";
          badgeEl.className = "badge badge-err";
          badgeEl.textContent = "HTTP " + res.status;
          return;
        }
        const data = await res.json();
        animateNumber(countEl, Number(data.count));
        badgeEl.className = "badge badge-ok";
        badgeEl.textContent = "HTTP 200 · Verified Count";
      } catch {
        countEl.className = "big-count suppressed";
        countEl.textContent = "API Offline";
        badgeEl.className = "badge badge-err";
        badgeEl.textContent = "Error";
      } finally {
        btn.disabled = false;
      }
    }

    async function loadHealth() {
      const dot = document.getElementById("health-dot");
      const text = document.getElementById("health-text");
      try {
        const res = await fetch("/health");
        if (res.ok) {
          dot.className = "dot live";
          text.textContent = "API Online";
        } else {
          dot.className = "dot warn";
          text.textContent = "API Degraded";
        }
      } catch {
        dot.className = "dot off";
        text.textContent = "API Offline";
      }
    }

    async function loadMeta() {
      const acctBody = document.getElementById("accounting-body");
      const transBody = document.getElementById("transform-body");
      try {
        const res = await fetch("/meta/summary");
        if (!res.ok) throw new Error("meta error");
        const data = await res.json();

        let totalSource = 0;
        let totalAudited = 0;
        let balancedCount = 0;
        let patientsCount = 0;

        acctBody.innerHTML = "";
        for (const r of data.accounting) {
          totalSource += r.source_rows;
          totalAudited += r.rejected_rows + r.duplicate_rows + r.excluded_text_rows;
          if (r.balanced) balancedCount += 1;
          if (r.source_file === "patients.csv") patientsCount = r.silver_rows;

          const denom = r.source_rows || 1;
          const pSil = (r.silver_rows / denom) * 100;
          const pTxt = (r.excluded_text_rows / denom) * 100;
          const pRej = (r.rejected_rows / denom) * 100;
          const pDup = (r.duplicate_rows / denom) * 100;

          const tr = document.createElement("tr");

          const tdFile = document.createElement("td");
          const fileName = document.createElement("div");
          fileName.className = "mono";
          fileName.style.fontWeight = "600";
          fileName.textContent = r.source_file;
          const bar = document.createElement("div");
          bar.className = "stack-bar";
          bar.title = `Silver ${pSil.toFixed(1)}% · Text ${pTxt.toFixed(1)}% · Rejected ${pRej.toFixed(1)}% · Dup ${pDup.toFixed(1)}%`;
          for (const [cls, pct] of [
            ["seg-silver", pSil],
            ["seg-text", pTxt],
            ["seg-rejected", pRej],
            ["seg-dup", pDup],
          ]) {
            const seg = document.createElement("div");
            seg.className = cls;
            seg.style.width = pct + "%";
            bar.appendChild(seg);
          }
          tdFile.append(fileName, bar);

          const makeNum = (val) => {
            const td = document.createElement("td");
            td.className = "num";
            td.textContent = fmt(val);
            return td;
          };

          const tdStatus = document.createElement("td");
          const badge = document.createElement("span");
          badge.className = "badge " + (r.balanced ? "badge-ok" : "badge-err");
          badge.textContent = r.balanced ? "Balanced" : "Mismatch";
          tdStatus.appendChild(badge);

          tr.append(
            tdFile,
            makeNum(r.source_rows),
            makeNum(r.silver_rows),
            makeNum(r.rejected_rows),
            makeNum(r.duplicate_rows),
            makeNum(r.excluded_text_rows),
            tdStatus
          );
          acctBody.appendChild(tr);
        }

        document.getElementById("kpi-patients").textContent = fmt(patientsCount);
        document.getElementById("kpi-source").textContent = fmt(totalSource);
        document.getElementById("kpi-audited").textContent = fmt(totalAudited);
        document.getElementById("kpi-balanced").textContent = balancedCount + " / " + data.accounting.length;

        transBody.innerHTML = "";
        if (!data.transformation_log.length) {
          const tr = document.createElement("tr");
          const td = document.createElement("td");
          td.colSpan = 3;
          td.style.color = "var(--muted)";
          td.textContent = "No cleaning rules triggered.";
          tr.appendChild(td);
          transBody.appendChild(tr);
        } else {
          for (const t of data.transformation_log) {
            const tr = document.createElement("tr");
            const tdF = document.createElement("td");
            tdF.className = "mono";
            tdF.textContent = t.file;
            const tdR = document.createElement("td");
            tdR.className = "mono";
            tdR.textContent = t.rule;
            const tdN = document.createElement("td");
            tdN.className = "num";
            tdN.textContent = fmt(t.rows_affected);
            tr.append(tdF, tdR, tdN);
            transBody.appendChild(tr);
          }
        }
      } catch {
        acctBody.innerHTML = '<tr><td colspan="7" style="color: var(--muted);">Run pipeline to generate gold.duckdb summary.</td></tr>';
        transBody.innerHTML = '<tr><td colspan="3" style="color: var(--muted);">No summary available.</td></tr>';
      }
    }

    function runCond() {
      const code = document.getElementById("cond-input").value.trim();
      const box = document.getElementById("cond-result");
      if (!code) return renderBox(box, "error", "Enter a SNOMED code first.", "Required");
      queryCount("/count/condition?code=" + encodeURIComponent(code), box, document.getElementById("cond-btn"));
    }

    function runMed() {
      const drug = document.getElementById("med-input").value.trim();
      const box = document.getElementById("med-result");
      if (!drug) return renderBox(box, "error", "Enter a generic drug name first.", "Required");
      queryCount("/count/medication?drug=" + encodeURIComponent(drug), box, document.getElementById("med-btn"));
    }

    function runLab() {
      const code = document.getElementById("lab-code").value.trim();
      const gt = document.getElementById("lab-gt").value.trim();
      const box = document.getElementById("lab-result");
      if (!code) return renderBox(box, "error", "Enter a LOINC code first.", "Required");
      const qs = new URLSearchParams({ code });
      if (gt !== "") qs.set("gt", gt);
      queryCount("/count/lab?" + qs.toString(), box, document.getElementById("lab-btn"));
    }

    document.getElementById("hero-refresh").addEventListener("click", loadHero);
    document.getElementById("cond-btn").addEventListener("click", runCond);
    document.getElementById("med-btn").addEventListener("click", runMed);
    document.getElementById("lab-btn").addEventListener("click", runLab);

    document.getElementById("cond-input").addEventListener("keydown", (e) => { if (e.key === "Enter") runCond(); });
    document.getElementById("med-input").addEventListener("keydown", (e) => { if (e.key === "Enter") runMed(); });
    document.getElementById("lab-code").addEventListener("keydown", (e) => { if (e.key === "Enter") runLab(); });
    document.getElementById("lab-gt").addEventListener("keydown", (e) => { if (e.key === "Enter") runLab(); });

    document.querySelectorAll("[data-target]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.getAttribute("data-target");
        const val = btn.getAttribute("data-val");
        if (target === "cond") {
          document.getElementById("cond-input").value = val;
          runCond();
        } else if (target === "med") {
          document.getElementById("med-input").value = val;
          runMed();
        }
      });
    });

    document.getElementById("lab-preset-hba1c").addEventListener("click", () => {
      document.getElementById("lab-code").value = "4548-4";
      document.getElementById("lab-gt").value = "5.7";
      runLab();
    });

    document.getElementById("lab-preset-403").addEventListener("click", () => {
      document.getElementById("lab-code").value = "4548-4";
      document.getElementById("lab-gt").value = "99";
      runLab();
    });

    loadHealth();
    loadHero();
    loadMeta();
